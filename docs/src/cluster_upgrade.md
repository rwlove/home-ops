# Cluster Upgrade Runbook

> **This is a retrospective.** Successive upgrades (1.34 → 1.34.7 patch
> and 1.34 → 1.35 on 2026-05-02/03, then **1.35.4 → 1.36.4 on
> 2026-08-22**, then 1.36.4 → 1.36.7 on 2026-12-08/09, then 1.36.7 → 1.36.8
> on 2026-12-17) were all executed against the Phase 3 procedure below.
> **1.36.8 → 1.37.4 and etcd 3.6.8 → 3.7.5 ran on 2026-12-27** as one
> unattended run of the ansible repo's `scripts/k8supgrade-chain.sh`
> (`docs/cs10-program.md` there), which now drives every upgrade: the
> windows, gates, Longhorn rebuild hold, Cilium/BGP check, package
> convergence and the etcd stage. The cluster is now on **v1.37.4** with
> **etcd 3.7.5** across all 11 nodes. Cilium 1.20.x is untested against
> 1.37 upstream; it ran it before the Cilium 1.21.0 GA (peer clusters had
> run 1.20.6 on 1.37/1.38 for weeks), with the per-node datapath gate as
> the proof. Node names below are as they were at the time of each run:
> on 2026-12-08/09 the beast VM worker7 became **worker4** and worker8 (the
> P40 node) became **worker7**, and every node except spark moved to
> CentOS Stream 10. Phase 3 (per-node procedure) is the reasoning behind
> the runner's steps; the "Phase 0 preflight" checklist and "Failure modes"
> table are the load-bearing references.

This runbook covers an in-place rolling upgrade of the cluster, planned
in May 2026 to bring all nodes to a single k8s 1.34 patch + cri-o 1.34,
then to k8s 1.35.

The cluster runs kubeadm with stacked etcd and kube-vip (DaemonSet) for
the control-plane VIP at `192.168.6.1`.

## 1.35.4 → 1.36.4 upgrade (2026-08-22)

Executed against the reusable Phase 3 procedure below. Target: **k8s
`v1.36.4`** (latest patch — 1.36.0–1.36.2 carry a kubelet memory-leak
regression fixed in 1.36.3; land on the latest), **cri-o `1.36.3`**.
Full package upgrades (`dnf upgrade -y` / apt) on every node per the
operator's instruction.

### Deltas from the 1.34→1.35 run (verify these before reusing)

- **All CentOS nodes are now RPM-tracked** (`rpm -qa | grep -cE
  '^(kubeadm|kubelet|kubectl|cri-o)-'` == 4 on every node, incl.
  worker5/worker6). The "alternate manual-install procedure" is
  retired for CentOS nodes.
- **`spark` is an 11th node** (Ubuntu 24.04 / containerd 2.2.1, arm64
  GB10). Its k8s binaries are apt-managed and `apt-mark hold`-ed; its
  NVIDIA driver is **apt-managed, not gpu-operator** (`driver.enabled:
  false` cluster-wide; `/run/nvidia/driver` is an empty stale mount).
  **Do NOT `apt full-upgrade` the driver on spark** — NVIDIA forum
  reports a routine apt bump to **580.173.02 bricks the GB10** (`nvidia-smi
  "No devices found"`), and NVIDIA's own guidance is to update the Spark
  driver only via the DGX Dashboard/OTA. On spark: `apt-mark hold` the
  `nvidia-driver-*`, `nvidia-kernel-*`, `linux-*-nvidia-hwe-*` and
  `nvidia-modprobe`/`nvidia-settings` packages; upgrade k8s + non-driver
  packages only; handle driver currency separately.
- **worker7 (P40; worker8 until 2026-12) NVIDIA must stay on R580** — `dnf upgrade` on worker7
  runs with `--exclude='nvidia*,cuda*,libnvidia*,kmod-nvidia*'`. Its kernel
  and the R580 driver packages are also `dnf versionlock`-ed (the
  cuda-rhel10 repo could otherwise jump the driver past Pascal's last
  branch), so a plain `dnf upgrade` leaves worker7 on its old kernel.
  After the other nodes take a new kernel, move worker7 with the ansible
  playbook described in [P40 § Kernel and driver versionlock](p40.md#kernel-and-driver-versionlock).
- **CoreDNS preflight gotcha (new with kubeadm 1.36):** `kubeadm upgrade
  plan/apply` fails preflight with `CoreDNSUnsupportedPlugins` /
  `CoreDNSMigration` because our Flux-managed CoreDNS (app 1.14.6) is not
  a version kubeadm can migrate. It is `dns.disabled: true` in the live
  `kubeadm-config`, so kubeadm must not touch it. Run apply with
  `--ignore-preflight-errors=CoreDNSUnsupportedPlugins,CoreDNSMigration
  --skip-phases=addon` (the `addon` phase is only CoreDNS + kube-proxy,
  both of which we own outside kubeadm — Cilium replaces kube-proxy).
  Verify the `coredns` Deployment image is still `1.14.6` after apply.
- **master1 is workload-heavy** — it is schedulable and hosts **8 CNPG
  primaries (including the `authelia` auth/ext-authz SPOF), `mon-k`
  (pinned), `osd-1`, and Longhorn replicas**. It therefore gets the full
  worker-style pre-drain (CNPG failover + Longhorn eviction + ceph gate +
  mon check), not a bare control-plane drain. Because it must go first
  for the minor-bump `apply`, split its steps: run `kubeadm upgrade
  apply` **without draining** (HA-protected, control-plane only), and do
  master1's heavy node-drain **last**, when the rest of the cluster is
  proven healthy. There is **no `cnpg` kubectl plugin** on master1 —
  trigger CNPG failover by deleting the primary pod (auto-promotes a
  healthy replica) rather than `kubectl cnpg promote`.

### Refined order for this run

1. `master1` — `kubeadm upgrade apply v1.36.4` only (no drain).
2. `master2` → `master3` — full node upgrade, one at a time, verify etcd
   quorum between (never concurrent — 2 down = lost quorum; master2 was a
   VM on beast at the time of this run, now bare metal).
3. Workers — `worker4 → worker3 → worker2 → worker6 → worker5 → worker1
   → worker7` (hardware-pinned last; the beast VMs were renamed in 2026-12: worker7 → worker4, the P40 VM worker8 → worker7).
4. `spark` — k8s-only (driver/kernel held), per the note above.
5. `master1` — full node drain **last** (8 CNPG failovers + mon-k +
   osd-1 + Longhorn).

### Gate between nodes

Ceph carries 3 pre-existing `AUTH_INSECURE_*` HEALTH_WARNs (CVE-2025-30156
key-type tail), so **do not gate on the literal `HEALTH_OK` string** — it
will never be clean. Gate on: all OSDs `up`/`in`, zero degraded/misplaced
PGs, target node `Ready` at `v1.36.4`, and (after masters) etcd quorum
3/3 synced.

### 1.36 feature adoption — deferred, not bundled

The upgrade PR carries **zero** feature changes. Adopt separately after
soak, in priority order: accelerated recursive SELinux relabel (GA,
auto-on — audit `seLinuxChangePolicy` first), pod-level in-place resize
(beta), HPA scale-to-zero (beta), user namespaces (GA), node log query
(GA), CSI volume group snapshots (GA). Verify each against the *deployed*
chart/arch before implementing.

### Watch-list for future upgrades — network-policy primitive (CCNP → KCNP)

**At each k8s upgrade, re-check `network-policy-api` maturity.** As of
2026-08-29 the cluster uses (and is expanding) Cilium-native
`CiliumClusterwideNetworkPolicy` (**CCNP**) for label-keyed egress
consolidation on top of the existing default-deny + 160 per-app
`CiliumNetworkPolicy`. The K8s-standard `ClusterNetworkPolicy` (**KCNP**,
`policy.networking.k8s.io` / AdminNetworkPolicy) is the CNI-agnostic future,
but today it is **`v1alpha1` and lacks egress + FQDN support** (both are
pre-beta NPEP roadmap items). That gap is disqualifying for *our* use: the
rules that dominate our policies are `toEntities: world` internet egress
(~44% of files) and `toFQDNs` — neither expressible in KCNP yet. So we stay
on **CCNP for the egress work now**; KCNP is deferred.

**Conversion checklist — ALL must hold before converting CCNP → KCNP:**

1. **Upstream API:** `network-policy-api` has shipped **egress + FQDN**
   support (both are pre-beta NPEP roadmap items today) and graduated to
   **beta/GA**.
2. **Cilium support (verify explicitly, do not assume):** the *then-current*
   Cilium release actually **implements the KCNP egress + FQDN features**.
   Cilium's KCNP support tracks the upstream spec and lags it — **base KCNP
   already works on our Cilium** (1.20.1, proven by the #13886 trial), but
   Cilium cannot implement egress/FQDN until the spec adds them. Check the
   deployed Cilium version's release notes / feature matrix at cutover time;
   a KCNP-capable Cilium for *ingress* is not evidence it does egress/FQDN.
3. **Pilot-verified:** confirmed on one namespace (Hubble-verified, per the
   CCNP rollout plan) before removing any CCNPs.

Don't convert on a k8s-version bump alone — items 1 and 2 are independent of
the k8s version. Context: zero of the four reference home-ops repos use KCNP;
the one that does dense network policy (bjw-s) is on CCNP. The #13886 trial
covers the ingress / admin-tier slice Cilium supports today.

### Optimizations & lessons from the 1.36 run — reuse these next time

The 1.36 run was hand-driven and iterated on live; the distilled, reusable
automation now lives in **[`tools/cluster-upgrade/`](https://github.com/rwlove/home-ops/tree/main/tools/cluster-upgrade)**
(`predownload.sh`, `rolling-upgrade.sh`, and a README). Start there next time.
The per-node critical path dropped from ~40 min to ~7–10 min once these were in.

**Speed optimizations (each safe; #2 needs an explicit "reduced-redundancy-OK"):**

1. **Pre-download packages in parallel first.** `dnf/apt --downloadonly
   --setopt=keepcache=1` across every node warms the cache so the real
   `dnf upgrade` installs from disk. Removes ~10 min of download per node.
2. **Clear Longhorn nodes by DELETE, not eviction.** `evictionRequested`
   rebuilds every replica off the node *before* removing it (~12–25 min/node).
   Instead, **delete** each replica that has a healthy copy on another node
   (instant) and only evict a replica that is its volume's *last* healthy copy.
   Longhorn re-replenishes the deleted replicas in the background afterward.
   Trades temporary redundancy for speed — get operator sign-off. worker1
   cleared in ~43 s this way vs. ~12–25 min by eviction.
3. **Faulted-only health gate.** Don't gate drains on full Longhorn health
   (that waits for rebuild-back churn). Block only if a volume is *faulted*
   (0 replicas). Degraded / reduced-redundancy proceeds.
4. **Idempotent orchestrator.** Skip nodes already at the target version →
   the run is safe to stop and relaunch (which happened repeatedly). The skip
   path also re-uncordons, so a node left cordoned by an abort self-heals.

**Failure modes hit in 1.36 (added to the table below):**

- **Longhorn dual instance-managers block the drain.** The 1.12.0→1.12.1 chart
  bump upgraded Longhorn's control plane but **not the data plane** — the engine
  image page showed the old engine holding *all* replica references, so every
  node ran an old + new IM, each with a `disruptionsAllowed:0` PDB that blocks
  `kubectl drain`. Workaround: after clearing replicas, **delete the node's now-
  empty IM pods** (`kubectl delete` bypasses the PDB). Real fix: a Longhorn
  **engine live-upgrade of all volumes**, done as separate maintenance *after*
  the k8s upgrade — never stacked on it.
- **Cordoned node + deleted OSD deadlock.** A drain's OSD-delete fallback plus an
  aborted run leaves the node cordoned with its OSD `Pending` → ceph stuck at
  N-1/N → the next `ceph_gate` hangs. **Uncordon** the node so the OSD
  reschedules.
- **Cordoned OSD host skipped by a Ceph upgrade** (2026-12-27, not a k8s run).
  Rook drops cordoned nodes from its storage node list, so a Ceph image bump
  leaves that host's OSD on the old version. Never let a Ceph image bump overlap
  a node left cordoned. See
  [Ceph image upgrades](storage_operations.md#ceph-image-upgrades--no-cordoned-osd-hosts).
- **Stalled replica rebuild.** A replica rebuilding from a source that was on an
  evicted node freezes (progress static, 0 MB/s). **Delete the stuck replica**
  so it re-rebuilds from a healthy source. (Clearing by delete avoids this.)
- **CoreDNS preflight (see 1.36 deltas above):** `--ignore-preflight-errors=
  CoreDNSUnsupportedPlugins,CoreDNSMigration --skip-phases=addon`.

### Stateful data integrity across reboots — MANDATORY (added after the 1.36.4 run)

The 1.36.4 run **silently rewound a household-facing media-server config volume**
(its library index + watch history) to a weeks-old state, while the media files
themselves — on a separate volume — were untouched. This is the most dangerous
class of upgrade damage because it is invisible until a user notices, and the
app is otherwise `Running` and healthy.

**Root-cause chain.** A node reboot was ungraceful (cri-o shutdown hang), so a
still-attached Longhorn **xfs** volume never got a clean unmount/fsync. On
remount xfs reported `Metadata LSN ahead of current LSN` (mount exit 32) and
only mounted after **`xfs_repair -L`, which zeroes the dirty log** — discarding
every write that was logged but not yet flushed. For a busy SQLite app whose
write-ahead log (`-wal`) had not been checkpointed into the main `.db`, that
discard rewound the database **far past "a few seconds"** — weeks of state. The
loss is proportional to un-checkpointed WAL, so it hits the *busiest* DBs
hardest: other `*-config-xfs` apps on the same reboot batch (the PVR /
media-management configs) came back current because their DBs were small and
flushed.

**Rules — apply on every upgrade:**

1. **Never reboot a node with Longhorn volumes still attached.** The Longhorn
   pre-drain step evicts *replicas* — that is **not** sufficient. After
   `kubectl drain`, **assert every Longhorn volume is `detached` from the node
   and `sync` the node** before issuing the reboot. A reboot that races the
   volume unmount is exactly what creates the dirty log. If a volume will not
   detach, **stop — do not force-reboot.**

   **Enforced in `tools/cluster-upgrade/rolling-upgrade.sh`:** after the package
   upgrade and immediately before the reboot, `longhorn_detach_gate` polls until
   no Longhorn volume reports `status.currentNodeID == <node>` (bounded at ~5
   min; an API error counts as "not safe"). On timeout it aborts non-zero
   *before* the reboot, naming the holder volumes. The script then runs `sync`
   on the node and triggers the reboot. The manual check below remains the
   reference for hand-run upgrades.

   ```sh
   # Must print nothing before rebooting <node>:
   kubectl get volumes.longhorn.io -n longhorn-system -o json | jq -r \
     --arg n "<node>.${SECRET_DOMAIN}" \
     '.items[] | select(.status.currentNodeID==$n) | .metadata.name'
   ssh root@<node>.${SECRET_DOMAIN} sync
   ```

2. **Take a deliberate pre-upgrade snapshot of stateful volumes.** The nightly
   Longhorn snapshot is what made recovery possible in 1.36.4 — but that was
   timing luck (it happened to be recent). Take an on-demand snapshot (or
   backup) of the DB-heavy volumes at the *start* of the run so best-known-good
   is fresh and clean.

3. **Make DB-heavy backups app-consistent.** Longhorn block snapshots are **not
   crash-consistent** for a live SQLite DB. For the busiest household-facing DB apps
   (the media server above all): enable the app's own scheduled DB backup to a
   separate PVC, **or** checkpoint the WAL (`PRAGMA wal_checkpoint(TRUNCATE)`)
   ahead of the snapshot, **or** scale the app down for the snapshot window.
   This converts a lossy block snapshot into a reliable restore point.

**Recovery — revert a Longhorn volume to a pre-upgrade snapshot.** If an app
returns with rewound data:

```sh
# 1. Stop the app so the volume detaches (suspend HR first so Flux won't re-scale).
flux -n <ns> suspend helmrelease <app>
kubectl -n <ns> scale statefulset <app> --replicas=0
# Wait until detached:
#   kubectl get volume <vol> -n longhorn-system -o jsonpath='{.status.state}'  == detached

# 2. snapshotRevert is a Longhorn ENGINE op, not a CRD field. Its API is
#    in-cluster only (longhorn-backend:9500). `kubectl port-forward` FAILS here
#    (the manager does not bind pod-localhost) — curl from INSIDE a manager pod:
MGR=$(kubectl -n longhorn-system get pod -l app=longhorn-manager -o name | head -1)
API=http://longhorn-backend:9500/v1 ; VOL=<vol> ; NODE=<node>.${SECRET_DOMAIN}
kx(){ kubectl -n longhorn-system exec "${MGR#pod/}" -c longhorn-manager -- sh -c "$1"; }
# List snapshots and pick a pre-upgrade daily (READY, created before the reboot):
kx "curl -s -X POST '$API/volumes/$VOL?action=snapshotList'"
SNAP=<daily-sn-...>
# Attach in maintenance mode (frontend disabled), wait state=attached + robustness=healthy:
kx "curl -s -X POST '$API/volumes/$VOL?action=attach' -H 'Content-Type: application/json' -d '{\"hostId\":\"'$NODE'\",\"disableFrontend\":true}'"
kx "curl -s -X POST '$API/volumes/$VOL?action=snapshotRevert' -H 'Content-Type: application/json' -d '{\"name\":\"'$SNAP'\"}'"
kx "curl -s -X POST '$API/volumes/$VOL?action=detach'"

# 3. Bring the app back.
kubectl -n <ns> scale statefulset <app> --replicas=1
flux -n <ns> resume helmrelease <app>   # gated by the destructive hook — needs explicit approval
```

Revert discards only snapshots *newer* than the target; older dailies and the
NFS backup remain as fallbacks. Verify a clean app startup afterward (SQLite
opens with **0 migrations**, no corruption warnings).

**Phase-5 restore list (settings toggled live for the run):**
`node-drain-policy` → `block-if-contains-last-replica`;
`replica-replenishment-wait-interval` → `600`; resume descheduler; etcd defrag;
then the deferred Longhorn engine upgrade + old-IM GC.

## State at the start of the upgrade (2026-05, pre-rename)

| Aspect | Reality |
|--------|---------|
| Control plane | 3 nodes (master1/2/3), HA via kube-vip DaemonSet |
| Workers | 7 nodes (worker2-8), each runs a Ceph OSD |
| Special hardware | worker7 = NVIDIA P40 GPU (worker8 until 2026-12); worker1 = Frigate Coral USB + Intel GPU + vlan-security |
| k8s | All nodes on 1.34.x, drift across `.2`/`.6`/`.7` |
| cri-o | master1 on 1.34.2 (modern); all others on 1.28.4 (legacy `el8` build, outside skew) |
| OS | master1 on CentOS Stream 10; all others on CentOS Stream 9 |
| etcd | 3.6.5 across all masters, healthy |
| Storage | Rook/Ceph (`ceph-block`), Longhorn (per-app named SCs), Garage (S3) |
| GitOps | Flux pulls from `home-ops-kubernetes` GitRepository |

## Phase 0 — Pre-flight (✅ done)

- ✅ Master1 stale kube-vip static pod removed
  (`/root/kube-vip.yaml.removed-20260502` is the rollback breadcrumb)
- ✅ etcd snapshot saved off-cluster
  (`~/cluster-backups/etcd-20260502/snapshot-prephase0-20260502.db`)
- ✅ `isv_cri-o_stable_v1.34.repo` pre-staged on all nodes via dnf —
  master1 already had it from its earlier rebuild
- ✅ `descheduler` HelmRelease suspended via the `disable-descheduler`
  commit pattern. Resume in Phase 5.
- ✅ Cilium 1.19.3 confirmed compatible with k8s 1.35 (Rook 1.19.5,
  CNPG 1.29.0, Istio 1.29.2 also confirmed)
- ✅ kube-vip DaemonSet already on v1.1.2; Renovate is tracking it
- ✅ API deprecation grep clean — no core k8s alpha/beta apiVersions
  used outside of vendor CRDs

## Per-node procedure (used in Phases 1–3)

The cri-o package swap, kubeadm upgrade, and kubelet bump all happen
inside the same drain window per node, so we drain once per node.

### Order

Standard "clean RPM" workers first, then the special cases, then masters.

1. `worker7` ✅ migrated 2026-05-02 — k8s 1.34.7 + cri-o 1.34.7
2. `worker3` — Intel GPU label but no pinned pods; **mon-f is pinned
   here, drain only when worker3 is the active mon target** (see
   "mon nodeSelector trap" below)
3. `worker2`
4. `worker1` — Frigate node. **Pre-suspend frigate, zigbee2mqtt,
   zwave-js-ui** via the `disable-<app>` GitOps pattern; expect brief
   recording / automation gap.
5. `worker7` (the P40 VM; worker8 until 2026-12) — NVIDIA. **Pre-suspend ollama** (comfyui now runs on spark). Carefully
   port the NVIDIA runtime stanza to a drop-in. Smoke-test with a
   `runtimeClassName: nvidia` pod before un-suspending.
6. `worker6` — **manual-install kubelet/cri-o**, requires the
   alternate procedure below (no `rm crio.conf`, use `dnf install`).
7. `worker5` — same alternate procedure as worker6.
8. `master3`
9. `master2` (kubelet already 1.34.7; cri-o still 1.28.4)
10. `master1` (last — already on 1.34.2 + cri-o 1.34.2; just kubelet
    patch bump). The VIP risk is bounded by master2/master3 kube-vip
    DaemonSet pods.

Never drain two masters concurrently. After each master, verify etcd
quorum:

```sh
kubectl exec -n kube-system etcd-master1.${SECRET_DOMAIN} -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status --cluster -w table
```

### Pre-flight before every node (lessons from 2026-05-02)

These checks **must** happen before draining any node. Skipping any of
them caused real damage on the first attempt at this phase.

1. **Drain Longhorn replicas off the target node FIRST, before
   `kubectl drain`.** Otherwise: when the node's longhorn-manager
   blips during the cri-o restart, every replica still on that node
   becomes inaccessible, and pods on OTHER nodes whose replicas are
   here go into CrashLoopBackOff. That cascades into CNPG PDBs
   blocking subsequent drains. Two ways to do this:

   **Via Longhorn UI** (preferred — visual confirmation):
   - Open the Longhorn UI (port-forward `longhorn-frontend` in
     `longhorn-system` if you don't have ingress wired up).
   - Node tab → click target node → "Edit Node" → set "Node
     Scheduling" to **Disable** AND "Eviction Requested" to **True**.
   - Watch the Volume tab — every volume with a replica on this node
     should show its replica count restoring on other nodes.
   - When the target node's "Replicas" count reaches 0, proceed.
   - **Re-enable scheduling and clear eviction after the node is back
     and you've uncordoned it**, otherwise replicas won't return.

   **Via kubectl** (equivalent):

   ```sh
   kubectl patch -n longhorn-system nodes.longhorn.io <node> \
     --type=merge -p '{"spec":{"allowScheduling":false,"evictionRequested":true}}'

   # Wait until no replicas remain on the node
   until [ "$(kubectl get replicas.longhorn.io -n longhorn-system -o json |
     jq -r --arg n "<node>" '.items[] | select(.spec.nodeID==$n) | .metadata.name' |
     wc -l)" = "0" ]; do sleep 10; done

   # … do the drain + upgrade + uncordon …

   # After uncordon and node Ready, restore Longhorn scheduling:
   kubectl patch -n longhorn-system nodes.longhorn.io <node> \
     --type=merge -p '{"spec":{"allowScheduling":true,"evictionRequested":false}}'
   ```

2. **Wait for `ceph -s` HEALTH_OK** before draining the next node.
   Not just "the previous node's OSD pod is Ready" — Rook creates
   dynamic per-host OSD PDBs (`rook-ceph-osd-host-<host>`) when an
   OSD is unavailable, with `MAX UNAVAILABLE: 1, ALLOWED DISRUPTIONS:
   0`. While ANY OSD-host PDB exists for ANY host, the next drain
   will hang indefinitely on its own host's PDB. This cost ~20
   minutes of stuck drain on worker3 because worker6 was still
   degraded in the background.

3. **Check mon nodeSelectors and don't drain a mon's pinned host
   while another mon is also down.** Rook pins each mon to a
   specific node and recreates them under new letters as nodes drop
   in/out:

   ```sh
   kubectl get pod -n rook-ceph -l app=rook-ceph-mon -o jsonpath='{range .items[*]}{.metadata.labels.mon}{"\t"}{.spec.nodeSelector.kubernetes\.io/hostname}{"\n"}{end}'
   ```

   Re-check before every node — the mon names shift (we saw c,e,f →
   c,e,g → c,e,h over a single afternoon as nodes drained). Draining
   a node hosting a pinned mon strands that mon — it cannot
   reschedule until the pin is satisfied again. **If two mons are
   pinned to drained nodes, ceph quorum is lost.** Drain pinned-mon
   nodes one at a time and let the mon come back before touching the
   next.

4. **Check the package install style on the target node.** Some
   nodes have `kubelet/kubeadm/kubectl/cri-o` installed via dnf
   (RPM-tracked). Others have manually-installed binaries (no RPM
   entries):

   ```sh
   ssh root@<node> 'rpm -qa | grep -cE "^(kubeadm|kubelet|kubectl|cri-o)-"'
   ```

   Returns 4 → standard procedure. Returns 0 → **alternate
   procedure** (don't `rm crio.conf`; use `dnf install` not `dnf
   upgrade`). Nodes known to be manual-install: worker5, worker6.

5. **CNPG primary failover**:

   ```sh
   for c in $(kubectl get pod -n databases -l 'cnpg.io/instanceRole=primary' \
       --field-selector spec.nodeName=<node>.${SECRET_DOMAIN} \
       -o jsonpath='{range .items[*]}{.metadata.labels.cnpg\.io/cluster}{"\n"}{end}'); do
     replica=$(kubectl get pod -n databases -l "cnpg.io/cluster=$c,cnpg.io/instanceRole=replica" \
       -o jsonpath='{range .items[?(@.spec.nodeName!="<node>.${SECRET_DOMAIN}")]}{.metadata.name}{"\n"}{end}' | head -1)
     kubectl cnpg promote -n databases "$c" "$replica"
   done
   ```

   Then poll `kubectl get pod -n databases -l 'cnpg.io/instanceRole=primary' --field-selector spec.nodeName=<node>...`
   until empty.

6. **Hardware-pinned pod suspension** (worker1: frigate +
   zigbee2mqtt + zwave-js-ui; worker7: ollama). Use the
   `disable-<app>` GitOps commit pattern, not `kubectl scale` —
   Flux will revert imperative scales. Wait for Flux reconciliation
   to actually take the pods down before draining.

### Standard per-worker procedure (RPM-tracked nodes)

For workers with RPM entries (rpm-qa returns 4 packages):

1. Pre-flight checks above.
2. **Drain**:

   ```sh
   kubectl drain <worker>.${SECRET_DOMAIN} \
     --ignore-daemonsets --delete-emptydir-data
   ```

3. **Package upgrade and kubelet config refresh**:

   ```sh
   ssh root@<worker>.${SECRET_DOMAIN} '
     # Drop the legacy crio.conf / .rpmnew. Order matters: only do
     # this RIGHT BEFORE the upgrade succeeds — leaving cri-o
     # without a config will trigger the "unsafe procfs detected"
     # runc error and break ALL pods on the node.
     rm -f /etc/crio/crio.conf /etc/crio/crio.conf.rpmnew /etc/crio/crio.conf.working

     # Single transaction: cri-o upgrade picks up the new isv repo
     # automatically since 1.34.7 > 1.28.4.
     dnf upgrade -y cri-o kubelet-1.34.7 kubeadm-1.34.7 kubectl-1.34.7

     kubeadm upgrade node
     systemctl daemon-reload
     systemctl restart crio
     systemctl restart kubelet
   '
   ```

4. **Smoke-test before uncordon**:

   ```sh
   ssh root@<worker>.${SECRET_DOMAIN} '
     systemctl is-active crio kubelet
     crictl info | grep -E "CgroupManagerName|DefaultRuntime"
     ls /etc/crio/crio.conf.d/   # should exist; legacy crio.conf should be gone
   '
   kubectl get node <worker>.${SECRET_DOMAIN} -o wide   # version + cri-o version match expected
   ```

5. **Uncordon**:

   ```sh
   kubectl uncordon <worker>.${SECRET_DOMAIN}
   ```

   Rook auto-clears any host noout flag on its own a few seconds
   after uncordon — don't manually unset it.
6. **Wait for `ceph -s` HEALTH_OK** (no OSDs down, no degraded PGs)
   before the next node. Do not skip this. Typically ~1–3 minutes.

### Alternate procedure for manual-install nodes (worker5, worker6)

These nodes have kubelet/cri-o binaries in `/usr/bin/` not tracked by
RPM. `dnf upgrade` cannot upgrade what it cannot see, and `rm
crio.conf` will break the node since the dnf step provides no
replacement.

1. Pre-flight checks (same as above).
2. **Drain** (same as above).
3. **Fresh-install via dnf** (overwrites the un-tracked binaries):

   ```sh
   ssh root@<worker>.${SECRET_DOMAIN} '
     # Stop services so we can replace running binaries cleanly
     systemctl stop kubelet
     systemctl stop crio

     # Move the manual binaries aside (rollback if dnf install fails)
     mv /usr/bin/kubelet  /usr/bin/kubelet.manual
     mv /usr/bin/kubeadm  /usr/bin/kubeadm.manual
     mv /usr/bin/kubectl  /usr/bin/kubectl.manual
     mv /usr/bin/crio     /usr/bin/crio.manual

     # Install the RPMs fresh (now they will be tracked)
     dnf install -y cri-o kubelet-1.34.7 kubeadm-1.34.7 kubectl-1.34.7

     # Now we can safely remove crio.conf — package provides drop-in
     rm -f /etc/crio/crio.conf /etc/crio/crio.conf.rpmnew /etc/crio/crio.conf.working

     kubeadm upgrade node
     systemctl daemon-reload

     # Multi-minor cri-o jumps (1.28 → 1.34) leave stale container
     # refs that hang internal_wipe forever. Skip the regular start;
     # do the kill+wipe+start dance up front.
     systemctl kill --signal=SIGKILL crio || true
     crio wipe -f
     systemctl start crio
     systemctl start kubelet

     # Verify and clean up rollback files only after success
     rpm -q cri-o kubelet kubeadm kubectl
     systemctl is-active crio kubelet
     # rm /usr/bin/*.manual-pre-1.34.7    # only after smoke-test confirms success
   '
   ```

4. Smoke-test, uncordon, wait for `HEALTH_OK` — same as above.

### P40 node (worker7, formerly worker8) extra steps

After the standard procedure:

```sh
ssh root@worker7.${SECRET_DOMAIN} 'cat > /etc/crio/crio.conf.d/20-nvidia.conf <<EOF
[crio.runtime.runtimes.nvidia]
runtime_path = "/usr/bin/nvidia-container-runtime"
runtime_root = "/run/nvidia"
runtime_type = "oci"
EOF
systemctl restart crio'
```

Smoke-test before resuming ollama / comfyui:

```sh
kubectl run nvidia-smoke --rm -i --restart=Never \
  --overrides='{"spec":{"runtimeClassName":"nvidia","nodeName":"worker7.${SECRET_DOMAIN}"}}' \
  --image=nvidia/cuda:12.0-base-ubuntu22.04 -- nvidia-smi
```

### Failure modes seen during the 1.34.2 → 1.34.7 (2026-05-02) and 1.34.7 → 1.35.4 (2026-05-03) upgrades

| Symptom | Root cause | Fix |
|---------|-----------|-----|
| Drain hangs ~indefinitely on `rook-ceph-osd-host-*` PDB | A previous node's OSD is still degraded; Rook's per-host PDB blocks all OSD evictions cluster-wide. On this homelab, ceph "Global Recovery Event" can run for an HOUR at default ~683 KB/s — far longer than the 30-min drain timeout suggests. | Two options: (1) wait for `ceph -s` HEALTH_OK and zero remapped/misplaced pgs; or (2) `kubectl delete pod -n rook-ceph rook-ceph-osd-N-...` directly — drain bypasses the eviction API once the pod is already terminating. Safe with 8 OSDs + 3-way replication for the ~10-min window. |
| New pods on a node fail with `runc create failed: unsafe procfs detected` | `/etc/crio/crio.conf` was removed but the new cri-o package didn't install | Restore `crio.conf` from a peer node's identical version (`scp root@<peer>:/etc/crio/crio.conf root@<broken>:/etc/crio/`), `systemctl restart crio` |
| `mon-X` stays Pending after drain | Mon is pinned via `nodeSelector` to the cordoned node | Uncordon the pinned node, mon comes back. Don't drain another mon's host until quorum is restored. (Note: Rook recreates mons under new letters as nodes drop in/out — re-check assignments before each drain.) |
| `dnf upgrade` reports `kubelet-1.34.7: No match for argument` | Node has manually-installed kubelet (no RPM entry) | Use the alternate procedure (`dnf install` after moving binaries aside). Affects worker5 and worker6. |
| `longhorn-manager-X` stuck CrashLoopBackOff with `bind: address already in use` on port 9502 | Old longhorn-manager process orphaned by a previous container; cri-o lost track of it but the binary is still bound | `ssh root@<node> 'pgrep -af "longhorn-manager -d daemon"'` → `kill -9 <pid>`; then `kubectl delete pod -n longhorn-system longhorn-manager-X` |
| Multiple CNPG replica pods stuck Init:CrashLoopBackOff on a recently-broken node | Their Longhorn volumes failed to attach during the node's outage; pods are now in 5-minute kubelet backoff | Once Longhorn recovers, `kubectl delete pod` each one to force immediate retry. Volume attaches succeed. |
| Replicas-cascading-CNPG-PDB-blocks-drain | One replica unhealthy in cluster X means PDB has 0 disruptions; subsequent drain anywhere blocks on cluster X's PDB | Heal the unhealthy replica before draining its peer's host. The Longhorn pre-drain step (above) prevents this. |
| cri-o stuck in `activating (start)` indefinitely after package upgrade; logs flood with `Killing container <id> failed: container does not exist` | cri-o's `internal_wipe = true` tries to kill phantom containers left in `/var/lib/containers/storage/` by the previous version, but their runc state in `/run/crun` is gone. Worse across multi-minor jumps (1.28 → 1.34). | `systemctl kill --signal=SIGKILL crio` → `crio wipe -f` (clears container refs, keeps images) → `systemctl start crio` → `systemctl start kubelet`. Hit on worker6 during the manual-install upgrade. |
| Suspended app stays at `replicas: 0` after the suspend HR is reverted | Manually scaling a StatefulSet/Deployment to 0 before drain (the post-suspend step that actually stops pods) sticks. Helm/Flux applying the un-suspended HR doesn't reset the imperative scale. | After reverting `disable-<app>`, `kubectl scale -n <ns> statefulset <app> --replicas=1` (or whatever the desired count is). Bit us repeatedly with frigate, ollama, comfyui. |
| Reboot scheduled with `(sleep 5 && systemctl reboot) &` never fires | The backgrounded subshell gets SIGHUPed when the SSH session ends, killing the sleep before it triggers reboot | Use `systemd-run --on-active=5s --unit=upgrade-reboot systemctl reboot` instead — runs as a transient systemd unit independent of the SSH session |
| Node boots into a kernel with no initramfs ("Kernel panic - VFS: Unable to mount root") | `dnf upgrade -y` installed a new kernel package but the dracut hook that generates `/boot/initramfs-<KVER>.img` failed silently | At grub, select an older kernel to boot. Once back, regenerate: `dracut -f /boot/initramfs-<KVER>.img <KVER>`. Then reboot. **Prevent it**: add an initramfs check before the reboot step (see procedure). |
| Initramfs check via `rpm -q kernel-core` fails on manual-install nodes | Worker5/6 don't have kernel-core in the RPM database; query returns "package kernel-core is not installed" and the check loop iterates over the wrong tokens | Use `ls -1 /boot/vmlinuz-* \| grep -v rescue \| sort -V \| tail -1 \| sed 's\|/boot/vmlinuz-\|\|'` instead — works on any node regardless of RPM tracking |
| crio + kubelet inactive after reboot (services disabled in systemd) | New cri-o/kubelet RPM install on top of an existing manual-install node resets the systemd unit enable state to disabled | Always `systemctl enable crio kubelet` *before* the reboot step, or after the reboot if you forgot |
| Longhorn instance-manager won't evict even though node has 0 replicas | Longhorn keeps the per-node instance-manager PDB at `disruptionsAllowed: 0` until `spec.evictionRequested: true` is set on the Longhorn node CR | Before drain: `kubectl patch -n longhorn-system nodes.longhorn.io <node> --type=merge -p '{"spec":{"allowScheduling":false,"evictionRequested":true}}'`. The Longhorn UI does this for you when you set "Disable Scheduling + Eviction Requested". After uncordon, restore: `'{"spec":{"allowScheduling":true,"evictionRequested":false}}'` |
| HelmRelease `spec.suspend: true` revert pushed to git, but cluster HR still shows `suspend: true` after Flux reconciles | Flux's helm-controller can get stuck on a transient state; observedGeneration matches but the spec doesn't reflect the new file | Direct patch: `kubectl patch hr -n <ns> <name> --type=merge -p '{"spec":{"suspend":null}}'`. Bit us with descheduler at the end of Phase 3. |
| App returns `Running`/healthy after an upgrade reboot but with **weeks-old data** (config/DB rewound; media files on their own volume fine) | Ungraceful reboot left a Longhorn **xfs** volume with a dirty log (`Metadata LSN ahead of current LSN`, mount exit 32); `xfs_repair -L` zeroed the log and discarded unflushed writes; a non-checkpointed SQLite WAL then rewound the DB far past "seconds". | Revert the volume to its last **pre-upgrade** Longhorn daily snapshot — see "Stateful data integrity across reboots" for the in-cluster `snapshotRevert` recipe. **Prevent:** assert volumes `detached` + `sync` before reboot; app-consistent DB backups for busy DB apps. |
| Static pod manifests (apiserver, controller-manager, scheduler, etcd) stay at the old patch version after `kubeadm upgrade node` on patch bumps | `kubeadm upgrade node` only refreshes the kubelet config + kubeconfig on patches; static pod images are only bumped via `kubeadm upgrade apply` (one master) or by the minor bump. So `apiserver: v1.34.2` can persist for months while kubelets are at 1.34.7. | Acceptable while inside the same minor. The next minor bump (`kubeadm upgrade apply v1.35.x`) refreshes them. |

### Master procedure

Same as worker, with two differences:

- **Master1 is special** (already on cri-o 1.34.x). Skip the cri-o swap;
  just do the k8s patch / minor bump. Master1 is also the last in the
  order for patch upgrades so the kube-vip VIP can fail over to
  master2/master3 during master1's drain.
- **First control plane in a minor bump** uses
  `kubeadm upgrade apply v1.X.Y`; the others use `kubeadm upgrade
  node`. The first one *must* be done before any others. Order in
  Phase 3 was: master1 (apply) → master2 (node) → master3 (node) →
  workers.

## Phase 3 — k8s minor bump (1.34 → 1.35), per-node procedure

The per-node procedure that actually worked across all 10 nodes for
the 2026-05-03 minor bump. Use this verbatim for future minor bumps —
it's substantially more robust than what's in the per-worker section
above (which was for the 1.34 patch upgrade).

### Phase 3 prep (once, before any node)

```sh
# Stage v1.35 repos on every node
ssh root@<every-node> 'cat > /etc/yum.repos.d/Kubernetes-1.35.repo <<EOF
[Kubernetes-1.35]
name=Kubernetes 1.35 Repo
baseurl=https://pkgs.k8s.io/core:/stable:/v1.35/rpm/
enabled=1
gpgcheck=1
gpgkey=https://pkgs.k8s.io/core:/stable:/v1.35/rpm/repodata/repomd.xml.key
EOF
cat > /etc/yum.repos.d/isv_cri-o_stable_v1.35.repo <<EOF
[isv_cri-o_stable_v1.35]
name=CRI-O v1.35 (Stable) (rpm)
baseurl=https://download.opensuse.org/repositories/isv:/cri-o:/stable:/v1.35/rpm/
gpgcheck=1
gpgkey=https://download.opensuse.org/repositories/isv:/cri-o:/stable:/v1.35/rpm/repodata/repomd.xml.key
enabled=1
EOF'

# etcd snapshot (off-cluster)
kubectl exec -n kube-system etcd-master1.${SECRET_DOMAIN} -- etcdctl ... snapshot save /var/lib/etcd/snapshot-prephase3-$(date +%Y%m%d).db
scp root@master1:/var/lib/etcd/snapshot-prephase3-*.db ~/cluster-backups/etcd-prephase3/

# Suspend descheduler (commit `new: disable-descheduler` + scale to 0)

# kubeadm upgrade plan (from the master that will receive `apply`)
ssh root@master1 'dnf install -y kubeadm-1.35.4 && kubeadm upgrade plan v1.35.4'
```

**CI render version.** The flate CI workflow renders every HelmRelease at
`kubernetesVersion` from `init/clusterconfiguration.yaml`, so bumping that
line in the upgrade PR moves CI to the new minor. flate's PR diff renders
both trees at the PR's version, so it can't show chart output that changes
with `.Capabilities.KubeVersion` (app-template ≥ 5.5.0 gates several fields
on ≥ 1.38). Before the upgrade PR merges, render by hand at both versions and
compare:

```sh
for v in <old> <new>; do
  flate build hr --path kubernetes/flux --supply .github/flate-supply.yaml \
    --kube-version "$v" --no-progress | yq ea -o=json -I=0 '[.]|.[]' | sort > "/tmp/hr-$v"
done
diff /tmp/hr-<old> /tmp/hr-<new>
```

Expect no difference unless a values file sets a version-gated field.

### First control plane (master1): `kubeadm upgrade apply`

```sh
# Pre-flight: CNPG primaries failover, set Longhorn evictionRequested=true
# (see standard worker procedure)

kubectl drain master1.${SECRET_DOMAIN} --ignore-daemonsets --delete-emptydir-data

ssh root@master1.${SECRET_DOMAIN} '
  set -eu
  kubeadm upgrade apply v1.35.4 --yes
  dnf install -y kubelet-1.35.4 kubectl-1.35.4
  dnf upgrade -y                       # full system, picks up new kernel + cri-o 1.35.x
  systemctl enable crio kubelet        # RPM upgrade can reset enable state
  systemd-run --on-active=5s --unit=upgrade-reboot systemctl reboot
'

# Wait for reboot + Ready, then uncordon. cri-o post-reboot recovery
# can take 60-120s of "activating" before settling.
```

### Other control planes (master2, master3): `kubeadm upgrade node`

Same as master1 but replace `kubeadm upgrade apply v1.35.4 --yes` with
`kubeadm upgrade node --config /etc/kubernetes/upgradeconfiguration.yaml`,
after syncing the node's kubelet patches. A bare `kubeadm upgrade node`
re-renders the kubelet config without the small-control-plane memory
override (see [Kubelet Tuning](kubelet_tuning.md)).
`tools/cluster-upgrade/rolling-upgrade.sh` does both. Wait for
`ceph -s HEALTH_OK` between each.

The upgrade also re-renders etcd on master2 and master3 with a one-member
`--initial-cluster` and without `--initial-cluster-state=existing`.
`kubeadm` always renders etcd that way (`CreateLocalEtcdStaticPodManifestFile`
passes no member list). It is harmless while the member's
`/var/lib/etcd` holds data, because etcd ignores both flags then. Never
start a member with an **empty** data directory from such a manifest: it
would form a separate one-node cluster. Remove the member and rejoin the
node instead (see
[Promote a worker to control plane](promote_worker_to_control_plane.md)).

### Workers (with hardware-pinned variants)

The robust per-worker block is:

```sh
# Pre-flight (do all of these IN ORDER):
# 1. Confirm Longhorn replicas on the node are 0 via UI eviction
#    (or `kubectl patch -n longhorn-system nodes.longhorn.io <node>
#    --type=merge -p '{"spec":{"allowScheduling":false,
#    "evictionRequested":true}}'` and wait for replicas to migrate).
# 2. Verify ceph HEALTH_OK and zero remapped/misplaced pgs.
# 3. Verify mons not pinned to this node — or accept 2/3 quorum.
# 4. CNPG primary failover for any primary on this node.
# 5. Hardware-pinned pod suspend (frigate / ollama / comfyui / zigbee /
#    zwave) via the `disable-<app>` GitOps commit pattern, plus
#    `kubectl scale ... --replicas=0` once Flux applies the suspend.

# Drain — with auto OSD-pod-delete after 60s if drain stalls on the
# Rook OSD-host PDB:
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data \
  --timeout=600s &
DRAIN_PID=$!
sleep 60
if kill -0 $DRAIN_PID 2>/dev/null; then
  REMAINING=$(kubectl get pods -A --field-selector spec.nodeName=<node> \
    -o wide 2>&1 | grep -vE \
    'cilium-|node-tuning|node-feature|node-problem|engine-image|longhorn-csi-plugin|longhorn-manager|multus|node-exporter|smartctl|vector-agent|nodeplugin|intel-gpu|NAME' \
    | wc -l)
  if [ "$REMAINING" -ge "1" ]; then
    OSD=$(kubectl get pod -n rook-ceph -l 'app=rook-ceph-osd' \
      --field-selector spec.nodeName=<node> \
      -o jsonpath='{.items[0].metadata.name}')
    [ -n "$OSD" ] && kubectl delete pod -n rook-ceph "$OSD" --grace-period=30
  fi
fi
wait $DRAIN_PID

# Upgrade + full system update + initramfs check + reboot:
ssh root@<node> 'set -eu
  dnf install -y kubeadm-1.35.4 kubelet-1.35.4 kubectl-1.35.4
  kubeadm upgrade node
  dnf upgrade -y                           # full system; may bump kernel + cri-o

  # Initramfs check via /boot (works on RPM and manual-install nodes)
  LATEST_K=$(ls -1 /boot/vmlinuz-* | grep -v rescue | sort -V | tail -1 \
    | sed "s|/boot/vmlinuz-||")
  if [ ! -f /boot/initramfs-${LATEST_K}.img ]; then
    dracut -f /boot/initramfs-${LATEST_K}.img $LATEST_K
  fi

  systemctl enable crio kubelet            # RPM upgrade can reset state
  systemd-run --on-active=5s --unit=upgrade-reboot systemctl reboot
'

# Wait for SSH back, services active, Ready, kubelet at v1.35.4.
# Then uncordon, restore Longhorn (allowScheduling=true,
# evictionRequested=false), revert the disable-<app> commit, scale
# the StatefulSet/Deployment back to 1.
```

### Phase 3 worker order (used 2026-05-03)

`worker7 → worker3 → worker2 → worker6 → worker5 → worker1 → worker8`.

These are pre-rename names. After the 2026-12 renames, old worker4 is now
worker1, old worker7 is now worker4, and old worker8 (the P40 VM) is now
worker7. Map the order with `kubectl get nodes` before reusing it.

The hardware-pinned ones go last so we don't suspend their workloads
longer than necessary.

## Phase 5 — verify and clean up

- All nodes show same kubelet + cri-o version: `kubectl get nodes -o wide`
- Flux reconciled: `flux get all -A | grep -v True`
- `ceph -s` is `HEALTH_OK`
- Run `tools/etcd-defrag.sh` (etcd grew during the upgrade)
- **Laptop kubeconfig is fresh.** `kubeadm upgrade` renews `admin.conf` on the
  masters but not the laptop's `~/.kube/config` copy. That copy expires one year
  after it was pulled, and `KubeClientCertificateExpiration` fires about 7 days
  before. `tools/cluster-upgrade/rolling-upgrade.sh` re-pulls it at the end. After a
  manual upgrade, re-pull it yourself:
  `scp root@master1.${SECRET_DOMAIN}:/etc/kubernetes/admin.conf ~/.kube/config.new && kubectl --kubeconfig ~/.kube/config.new get --raw /readyz && mv ~/.kube/config.new ~/.kube/config`
- **Resume descheduler**: `git revert <disable-descheduler sha>` and
  push. Same for any hardware-pinned `disable-<app>` commits made
  along the way.
- Update this runbook with anything new that bit you, before memory
  fades.

## Rollback

In-place RPM downgrade is messy, especially for kubelet across a minor
boundary. Realistic rollback paths:

- Per-node, *before* `kubeadm upgrade apply` on the first master: roll
  back is just `dnf downgrade kubeadm kubelet kubectl` to 1.34 + put
  the old `crio.conf` back (it's saved as `crio.conf.rpmsave` after the
  package swap).
- Per-node, *after* `kubeadm upgrade apply`: bring forward the rest of
  the cluster. Don't try to roll back the apiserver minor.
- Catastrophic (etcd corruption, control plane unrecoverable): restore
  from `~/cluster-backups/etcd-20260502/snapshot-prephase0-20260502.db`
  via [the kubeadm etcd recovery procedure][1]. **This is a last
  resort and has not been tested in this homelab.** It assumes you
  have at least one master with the original PKI intact and can
  `etcdctl snapshot restore` to a fresh data dir, then restart etcd
  static pods.

[1]: https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/#restoring-an-etcd-cluster
